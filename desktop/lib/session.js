'use strict';

/**
 * Encrypted-at-rest session token storage for email/password sign-in.
 *
 * Uses Electron's safeStorage (OS keychain-backed) so the bearer token never
 * sits in plaintext on disk. When encryption is unavailable we keep the
 * session in memory only for the current run (persisted:false) — we
 * deliberately do NOT fall back to writing the token in plaintext.
 */

const fs = require('fs');
const path = require('path');

const SESSION_FILENAME = 'session.json';
const ENVELOPE_VERSION = 1;

/** @type {{ token: string, user: object, expiresAt: string|null, savedAt: string } | null} */
let memoryOnly = null;

function sessionPath(userDataPath) {
  return path.join(userDataPath, SESSION_FILENAME);
}

function isAvailable() {
  try {
    const { safeStorage } = require('electron');
    return !!(safeStorage && typeof safeStorage.isEncryptionAvailable === 'function'
      && safeStorage.isEncryptionAvailable());
  } catch {
    return false;
  }
}

function _safeStorage() {
  return require('electron').safeStorage;
}

/**
 * @returns {{ token: string, user: object|null, expiresAt: string|null, savedAt: string, persisted: boolean } | null}
 */
function load(userDataPath) {
  if (memoryOnly) {
    return { ...memoryOnly, persisted: false };
  }

  const file = sessionPath(userDataPath);
  let raw;
  try {
    raw = fs.readFileSync(file, 'utf8');
  } catch {
    return null;
  }

  let envelope;
  try {
    envelope = JSON.parse(raw);
  } catch {
    _deleteQuiet(file);
    return null;
  }

  if (!envelope || envelope.v !== ENVELOPE_VERSION || envelope.enc !== 'safeStorage'
      || typeof envelope.data !== 'string') {
    _deleteQuiet(file);
    return null;
  }

  if (!isAvailable()) {
    // Can't decrypt — treat as no session (don't leave a dead file forever).
    _deleteQuiet(file);
    return null;
  }

  let plain;
  try {
    const buf = Buffer.from(envelope.data, 'base64');
    plain = _safeStorage().decryptString(buf);
  } catch {
    _deleteQuiet(file);
    return null;
  }

  let payload;
  try {
    payload = JSON.parse(plain);
  } catch {
    _deleteQuiet(file);
    return null;
  }

  if (!payload || typeof payload.token !== 'string' || !payload.token.trim()) {
    _deleteQuiet(file);
    return null;
  }

  return {
    token: payload.token,
    user: payload.user || null,
    expiresAt: payload.expires_at || payload.expiresAt || null,
    savedAt: payload.saved_at || payload.savedAt || null,
    persisted: true,
  };
}

/**
 * @param {string} userDataPath
 * @param {{ token: string, user?: object, expiresAt?: string|null }} session
 * @returns {{ persisted: boolean }}
 */
function save(userDataPath, session) {
  const token = session && typeof session.token === 'string' ? session.token.trim() : '';
  if (!token) {
    clear(userDataPath);
    return { persisted: false };
  }

  const payload = {
    token,
    user: session.user || null,
    expires_at: session.expiresAt || null,
    saved_at: new Date().toISOString(),
  };

  if (!isAvailable()) {
    // Encryption unavailable: keep in memory only for this run — never write
    // the token in plaintext to disk.
    memoryOnly = {
      token: payload.token,
      user: payload.user,
      expiresAt: payload.expires_at,
      savedAt: payload.saved_at,
    };
    return { persisted: false };
  }

  memoryOnly = null;
  let encrypted;
  try {
    encrypted = _safeStorage().encryptString(JSON.stringify(payload));
  } catch {
    memoryOnly = {
      token: payload.token,
      user: payload.user,
      expiresAt: payload.expires_at,
      savedAt: payload.saved_at,
    };
    return { persisted: false };
  }

  const envelope = {
    v: ENVELOPE_VERSION,
    enc: 'safeStorage',
    data: Buffer.from(encrypted).toString('base64'),
  };

  const file = sessionPath(userDataPath);
  const dir = path.dirname(file);
  fs.mkdirSync(dir, { recursive: true });
  const tmp = file + '.tmp';
  fs.writeFileSync(tmp, JSON.stringify(envelope), { mode: 0o600 });
  fs.renameSync(tmp, file);
  try {
    fs.chmodSync(file, 0o600);
  } catch {
    /* best-effort */
  }
  return { persisted: true };
}

function clear(userDataPath) {
  memoryOnly = null;
  _deleteQuiet(sessionPath(userDataPath));
}

function _deleteQuiet(file) {
  try {
    fs.unlinkSync(file);
  } catch {
    /* ignore */
  }
}

module.exports = {
  load,
  save,
  clear,
  isAvailable,
  sessionPath,
};

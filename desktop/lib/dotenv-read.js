'use strict';

const fs = require('fs');
const path = require('path');

/**
 * Minimal KEY=VALUE reader for the repo's ../.env (relative to desktop/).
 * Strips surrounding quotes, ignores comments and blank lines.
 * No dependency on dotenv.
 */
function readEnvFile(envPath) {
  const out = {};
  let raw;
  try {
    raw = fs.readFileSync(envPath, 'utf8');
  } catch {
    return out;
  }
  for (const line of raw.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith('#')) continue;
    const eq = trimmed.indexOf('=');
    if (eq <= 0) continue;
    const key = trimmed.slice(0, eq).trim();
    let val = trimmed.slice(eq + 1).trim();
    if (
      (val.startsWith('"') && val.endsWith('"')) ||
      (val.startsWith("'") && val.endsWith("'"))
    ) {
      val = val.slice(1, -1);
    }
    out[key] = val;
  }
  return out;
}

/**
 * Defaults for first-run settings bootstrap.
 * @returns {{ token: string, port: number }}
 */
function bootstrapFromRepoEnv(desktopDir) {
  const envPath = path.resolve(desktopDir, '..', '.env');
  const env = readEnvFile(envPath);
  const token = (env.AANYA_API_TOKEN || '').trim();
  const portRaw = (env.AANYA_PORT || '').trim();
  const port = Number.parseInt(portRaw, 10);
  return {
    token,
    port: Number.isFinite(port) && port > 0 ? port : 8010,
  };
}

module.exports = { readEnvFile, bootstrapFromRepoEnv };

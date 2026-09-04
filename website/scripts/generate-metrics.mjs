#!/usr/bin/env node
// Computes the four homepage "record" stats live from the database, before
// every build. Never fails the build: if the database can't be reached, it
// falls back to a committed snapshot (or a last-resort one) and exits 0.

import { spawnSync } from "node:child_process";
import { existsSync, readFileSync, writeFileSync, mkdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = dirname(fileURLToPath(import.meta.url));
const OUT_PATH = join(__dirname, "..", "data", "metrics.json");

const CONNECTION_STRING =
  process.env.DATABASE_URL || "postgresql://localhost:5432/agent";

// Exact metric definitions — see website README / the site's "record" section.
const QUERIES = {
  actions_done: "select count(*) from actions where status='ok';",
  things_remembered:
    "select count(*) from memories where superseded_by is null and (valid_until is null or valid_until > now());",
  jobs_completed: "select count(*) from tasks where status='done';",
  requests_acted:
    "select count(distinct e.id) from exchanges e join actions a on a.exchange_id = e.id and a.status='ok';",
};

// Last-resort values, used only if no snapshot exists yet AND the database
// can't be reached at all (e.g. a fresh checkout on a machine with no data
// store configured). Verified real values as of 2026-09-04.
const LAST_RESORT_SNAPSHOT = {
  generated_at: "2026-09-04T00:00:00.000Z",
  actions_done: 11752,
  things_remembered: 2286,
  jobs_completed: 220,
  requests_acted: 1118,
};

function runQuery(sql) {
  const result = spawnSync(
    "psql",
    ["-t", "-A", "-c", sql, CONNECTION_STRING],
    { encoding: "utf8", timeout: 15000 },
  );
  if (result.status !== 0 || result.error) {
    throw new Error(result.stderr?.trim() || result.error?.message || "query failed");
  }
  const value = parseInt(String(result.stdout).trim(), 10);
  if (!Number.isFinite(value)) {
    throw new Error(`unexpected output: ${result.stdout}`);
  }
  return value;
}

function fallback() {
  if (existsSync(OUT_PATH)) {
    console.log("[metrics] database unavailable — using committed snapshot");
    return;
  }
  mkdirSync(dirname(OUT_PATH), { recursive: true });
  writeFileSync(OUT_PATH, JSON.stringify(LAST_RESORT_SNAPSHOT, null, 2) + "\n");
  console.log(
    "[metrics] database unavailable — no snapshot found, wrote last-resort values",
  );
}

function main() {
  let metrics;
  try {
    metrics = {
      generated_at: new Date().toISOString(),
      actions_done: runQuery(QUERIES.actions_done),
      things_remembered: runQuery(QUERIES.things_remembered),
      jobs_completed: runQuery(QUERIES.jobs_completed),
      requests_acted: runQuery(QUERIES.requests_acted),
    };
  } catch (err) {
    fallback();
    return;
  }

  mkdirSync(dirname(OUT_PATH), { recursive: true });
  writeFileSync(OUT_PATH, JSON.stringify(metrics, null, 2) + "\n");
  console.log("[metrics] wrote website/data/metrics.json");
}

main();
process.exit(0);

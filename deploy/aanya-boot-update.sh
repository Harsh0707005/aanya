#!/usr/bin/env bash
# Pull the latest committed code on every boot, BEFORE aanya-server starts.
#
# Why: aanya-server runs on a PERSISTENT spot request. On interruption AWS
# relaunches a replacement from the baked AMI — a fixed code snapshot. Deploys
# made after the last AMI bake (the normal case: every push auto-deploys to the
# running instance, not the AMI) would be reverted to the AMI's snapshot until
# the next push happened to re-trigger a webhook deploy. This closes that gap:
# a relaunched instance fast-forwards to origin/main at boot, so it always comes
# up on the latest code, not stale AMI code. Paired with aanya-eip-associate
# (which re-grabs the Elastic IP at boot), a spot interruption now fully
# self-heals: right address AND right code.
#
# Best-effort: a fetch failure (no network yet, GitHub hiccup) must NOT block
# the server from starting on whatever code the AMI already has — degrade to
# "serve stale" rather than "don't serve".
set -uo pipefail

REPO=/opt/aanya
BRANCH=main
log() { echo "[aanya-boot-update] $*"; }

cd "$REPO" 2>/dev/null || { log "repo $REPO missing; skipping"; exit 0; }

# root running git over a repo owned by 'ubuntu' trips git's dubious-ownership
# guard, and --global config needs a HOME the systemd context may not have.
# Inline `-c safe.directory` sidesteps both, independent of environment.
GIT="git -c safe.directory=$REPO -c safe.directory=*"

before=$($GIT rev-parse --short HEAD 2>/dev/null || echo unknown)

if ! timeout 60 $GIT fetch origin --quiet 2>/dev/null; then
  log "git fetch failed (no network / GitHub down) — starting on baked code $before"
  exit 0
fi

if ! $GIT reset --hard "origin/$BRANCH" >/dev/null 2>&1; then
  log "git reset failed — starting on $before"
  exit 0
fi

after=$($GIT rev-parse --short HEAD 2>/dev/null || echo unknown)
if [ "$before" = "$after" ]; then
  log "already at latest ($after)"
else
  log "updated $before -> $after; syncing deps"
  timeout 300 /opt/aanya/.venv/bin/pip install -e . -q 2>/dev/null \
    && log "deps synced" || log "pip install skipped/failed (non-fatal)"
fi
exit 0

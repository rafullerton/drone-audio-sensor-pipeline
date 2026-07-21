#!/bin/bash
# Deploy-on-merge for the admin container app.
#
# WHY: the admin Dockerfile COPYs the gitignored proprietary ganon_v4_pkg/, so a
# clean CI runner can't build it — and Azure Gov cloud auth lives on the ops box.
# Multiple chats hand-deploying admin race each other (a build cut before another's
# merge silently reverts it). This watcher makes admin track main automatically:
# when origin/main advances with an admin-relevant change, it rebuilds+deploys from
# an ISOLATED detached worktree (with ganon_v4_pkg seeded in) so it never disturbs
# interactive work in the main checkout. Runs via launchd (com.admin.autodeploy).
set -uo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
WT="$HOME/.admin-deploy-wt"
LOG="$REPO/bench_telemetry/admin_autodeploy.log"   # bench_telemetry is gitignored
RG="BattleLabAFTAC"; APP="drone-audio-admin"
log(){ echo "$(date -u +%FT%TZ) $*" >> "$LOG"; }

[ -d "$WT" ] || { log "ERROR: worktree $WT missing — run: git worktree add --detach $WT origin/main"; exit 1; }

git -C "$REPO" fetch origin main -q 2>/dev/null || { log "fetch failed (transient)"; exit 0; }
REMOTE="$(git -C "$REPO" rev-parse --short origin/main)"
LIVE="$(az containerapp show -g "$RG" -n "$APP" --query 'properties.template.containers[0].image' -o tsv 2>/dev/null | sed 's/.*://')"
[ -z "$LIVE" ] && { log "could not read live image — skip"; exit 0; }
[ "$LIVE" = "$REMOTE" ] && exit 0    # already on the latest main

# If the live tag is a real commit, only redeploy when admin/ (or the deploy script)
# actually changed since it — don't rebuild admin for a GANON-only main change.
if git -C "$REPO" cat-file -e "${LIVE}^{commit}" 2>/dev/null; then
  if git -C "$REPO" diff --quiet "$LIVE" "$REMOTE" -- admin/ scripts/deploy_service.sh 2>/dev/null; then
    exit 0
  fi
fi

git -C "$WT" checkout --detach origin/main -q 2>/dev/null || { log "worktree checkout failed"; exit 0; }
cp -R "$REPO/admin/ganon_v4_pkg" "$WT/admin/" 2>/dev/null || true
log "admin change on main $REMOTE (live $LIVE) — building+deploying"
if (cd "$WT" && bash scripts/deploy_service.sh "$APP" admin) >> "$LOG" 2>&1; then
  log "deployed admin $REMOTE OK"
else
  log "DEPLOY FAILED for $REMOTE (see above)"
fi

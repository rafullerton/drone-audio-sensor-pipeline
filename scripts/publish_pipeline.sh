#!/usr/bin/env bash
# Publish a SCRUBBED mirror of this repo to the private backup
# jwehlen-cell/drone-audio-sensor-pipeline.
#
# This working repo keeps its FULL history (which still contains third-party
# model code in old commits — Ganon/QST/Kilo — from before the de-vendor). We
# never push that history directly. Instead: clone -> git filter-repo strips the
# model paths from ALL history -> force-push the clean result. filter-repo is
# deterministic, so re-running produces a stable scrubbed history (only new
# commits change). The local repo and the mirror intentionally diverge — do NOT
# add the mirror as this repo's push remote.
#
# Requires: git-filter-repo, gh auth. Run from the repo root: ./scripts/publish_pipeline.sh
set -euo pipefail

MIRROR="jwehlen-cell/drone-audio-sensor-pipeline"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

# Every path that has EVER held third-party model code / operational data.
PATHS=(
  detector/kilo_selftest.py
  detector/src/detector/models/kilo.py
  review/seed/qst_signatures_raw.json
  review/seed/refresh_from_qst.py
  shaw_bridge/src/shaw_bridge/qst.py
  validator/src/validator/ganon.py
  validator/src/validator/ganon_v4.py
  validator/src/validator/kilo_validator.py
)
GLOBS=( 'validator/ganon_pkg/*' 'validator/ganon_v4_pkg/*' )

git clone --quiet "$ROOT" "$TMP/pub"
cd "$TMP/pub"
args=(); for p in "${PATHS[@]}"; do args+=(--path "$p"); done
for g in "${GLOBS[@]}"; do args+=(--path-glob "$g"); done
git filter-repo --force --invert-paths "${args[@]}"

# Safety gate: refuse to push if anything sensitive survived.
if git log --all --pretty=format: --name-only | sort -u \
   | grep -iE 'ganon|qst|kilo|signatures_raw' | grep -v '^$'; then
  echo "ABORT: sensitive path still present after scrub" >&2; exit 1
fi

git remote add mirror "https://github.com/$MIRROR.git"
git push --force mirror main
echo "published scrubbed mirror -> $MIRROR"

#!/usr/bin/env bash
# Build + roll ONE Container App using the repo conventions:
#   - image repo == container-app name (drone-audio-*), 1:1
#   - primary tag = git SHORT SHA (immutable, traceable to a commit) + a moving :latest
#
# Use this for the manually-built services (admin, gov_receiver, resampler,
# archiver, voice-filter, tak-receiver, detector-16k/owa, validator-specter,
# tracker, gov-worker, tier_sync, qst). The CI-built four (ingest, detector,
# validator, tak_publisher) already follow this via .github/workflows/build-images.yml.
#
# Usage:  scripts/deploy_service.sh <container-app-name> <build-context-dir>
#   e.g.  scripts/deploy_service.sh drone-audio-admin admin
#         scripts/deploy_service.sh drone-audio-voice-filter ast_filter
#
# Why: kills the old "deploy-epoch feature tag" scheme (admin:car-start-v1, etc.)
# where a tag denotes when-deployed, not what-code — you couldn't map tag -> commit.
set -euo pipefail

APP="${1:?usage: deploy_service.sh <container-app-name> <build-context-dir>}"
DIR="${2:?usage: deploy_service.sh <container-app-name> <build-context-dir>}"
RG="${RG:-BattleLabAFTAC}"
ACR="${ACR:-droneaudioacrmchmr}"

[ -d "$DIR" ] || { echo "no build dir: $DIR" >&2; exit 1; }
SHA="$(git rev-parse --short HEAD)"
if [ -n "$(git status --porcelain)" ]; then
  echo "WARNING: working tree is dirty — $APP:$SHA won't correspond to a clean commit." >&2
fi

# The admin image ships TWO GANON engines for the Replay tab: the v4 package it
# vendors itself, and Navi's local_white engine, which lives in navi/ganon_pkg.
# The build context is ./admin, so Navi's package has to be staged inside it
# first. Both are git-tracked subtrees, so this always has a source to copy.
if [ "$DIR" = "admin" ] && [ -d navi/ganon_pkg ]; then
  echo "==> staging navi/ganon_pkg -> admin/navi_ganon_pkg (Replay: Navi backend)"
  rm -rf admin/navi_ganon_pkg
  cp -R navi/ganon_pkg admin/navi_ganon_pkg
fi

LS="$(az acr show -n "$ACR" --query loginServer -o tsv)"
echo "==> build $APP:$SHA (+ :latest) from ./$DIR"
az acr build --registry "$ACR" --image "$APP:$SHA" --image "$APP:latest" "./$DIR"

echo "==> roll $APP -> $LS/$APP:$SHA"
az containerapp update -g "$RG" -n "$APP" --image "$LS/$APP:$SHA" \
  --query "{app:name,image:properties.template.containers[0].image,prov:properties.provisioningState}" -o json

echo "done: $APP now on $SHA"

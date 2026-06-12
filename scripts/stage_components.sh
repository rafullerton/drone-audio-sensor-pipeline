#!/usr/bin/env bash
# Stage the de-vendored model components onto local disk so this (model-agnostic)
# pipeline repo can build. A fresh clone has the cascade + simulator + infra but
# NOT the model-specific code — that's owned by private component repos and
# pulled here at build (Docker COPY reads disk; .gitignore only stops tracking).
#
#   GANON v4  -> jwehlen-cell/ganon-v4
#   Kilo Lani -> jwehlen-cell/kilo-lani
#   QST       -> jwehlen-cell/qst-client
#
# Requires gh auth (private repos). Run from the pipeline repo root:
#   ./scripts/stage_components.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

clone() { gh repo clone "jwehlen-cell/$1" "$TMP/$1" -- --depth 1 --quiet; }

echo "cloning component repos..."
clone ganon-v4; clone kilo-lani; clone qst-client

echo "staging GANON v4 ..."
# Full package (mirrors validator/Dockerfile COPY ganon_v4_pkg/).
rsync -a --exclude '.git' --exclude 'pipeline' "$TMP/ganon-v4/" "$ROOT/validator/ganon_v4_pkg/"
cp "$TMP/ganon-v4/pipeline/validator_ganon_v4.py" "$ROOT/validator/src/validator/ganon_v4.py"
# The admin bundles the same package for the Replay tab (admin/Dockerfile COPY).
rsync -a --exclude '.git' --exclude 'pipeline' "$TMP/ganon-v4/" "$ROOT/admin/ganon_v4_pkg/"

echo "staging Kilo Lani ..."
mkdir -p "$ROOT/detector/models" "$ROOT/validator/models"
cp "$TMP/kilo-lani/"*.keras "$ROOT/detector/models/" 2>/dev/null || true
cp "$TMP/kilo-lani/"*.keras "$ROOT/validator/models/" 2>/dev/null || true
cp "$TMP/kilo-lani/pipeline/detector_kilo.py"  "$ROOT/detector/src/detector/models/kilo.py"
cp "$TMP/kilo-lani/pipeline/kilo_validator.py" "$ROOT/validator/src/validator/kilo_validator.py"
cp "$TMP/kilo-lani/pipeline/kilo_selftest.py"  "$ROOT/detector/kilo_selftest.py"

echo "staging QST ..."
cp "$TMP/qst-client/qst.py" "$ROOT/shaw_bridge/src/shaw_bridge/qst.py"
cp "$TMP/qst-client/pipeline/refresh_from_qst.py" "$ROOT/review/seed/refresh_from_qst.py"
# QST signatures (review seed) are operational data — regenerate, don't vendor:
#   python review/seed/refresh_from_qst.py   (needs QST creds)

echo "done. staged components are gitignored; builds (Docker COPY) now have them."

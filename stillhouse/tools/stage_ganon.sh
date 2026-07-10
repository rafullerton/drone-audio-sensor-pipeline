#!/usr/bin/env bash
#
# Stage the REAL GANON v6p package + models into the Stillhouse Chaquopy sources,
# so the app runs the ACTUAL cloud detector on-device (numerically identical, no
# port). Mirrors validator/ganon_v4_pkg staging: the ganon-v4 code is proprietary
# and gitignored here — this copies it into app/src/main/python/ganon_pkg/ where
# ganon_bridge.py imports it. Run before an APK build (and after refreshing the
# ganon-v4 source).
#
# Source of truth: validator/ganon_v4_pkg/ (already staged there by
# scripts/stage_components.sh). If that's absent, run the repo's
# scripts/stage_components.sh first to pull the private ganon-v4 repo.
#
# Usage:  stillhouse/tools/stage_ganon.sh
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$HERE/../../validator/ganon_v4_pkg"
DST="$HERE/../app/src/main/python/ganon_pkg"

[ -d "$SRC" ] || { echo "ganon-v4 not staged at $SRC — run scripts/stage_components.sh first" >&2; exit 1; }

mkdir -p "$DST/models"
# The .py modules + configs + template banks the detector loads at runtime.
cp "$SRC"/*.py "$DST"/ 2>/dev/null || true
cp "$SRC"/*.json "$DST"/ 2>/dev/null || true
cp "$SRC"/*.npz "$DST"/ 2>/dev/null || true
# The joblib TP/FP gate models (bound to sklearn 1.8.0 — see build.gradle pip pin).
cp "$SRC"/models/*.joblib "$DST/models"/ 2>/dev/null || true

echo "staged GANON -> $DST"
echo "  $(ls "$DST"/*.py 2>/dev/null | wc -l | tr -d ' ') modules, "\
"$(ls "$DST"/*.json 2>/dev/null | wc -l | tr -d ' ') configs, "\
"$(ls "$DST"/*.npz 2>/dev/null | wc -l | tr -d ' ') template banks, "\
"$(ls "$DST"/models/*.joblib 2>/dev/null | wc -l | tr -d ' ') models"
echo "NOTE: this dir is gitignored — the ganon-v4 package is proprietary and never committed."

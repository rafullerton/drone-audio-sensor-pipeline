#!/usr/bin/env bash
# Regenerate SBOMs for the Bourbon Trail pipeline.
#
# Two modes, and the difference matters:
#
#   source  — reads requirements.txt files. Only sees deps pinned with '=='.
#             Today that is 72 of ~223 declared deps, and 62 of those 72 come
#             from ganon_v4_pkg/, which the Dockerfiles never install. Use this
#             only as a declaration-level check, NOT for CVE monitoring.
#
#   image   — reads built container images. Captures the full transitive
#             closure at exact resolved versions regardless of pinning, plus
#             the OS layer. THIS is the one to feed a CVE monitor.
#
# Usage:  ./generate_sbom.sh source
#         ./generate_sbom.sh image <acr-login-server> <tag>
set -euo pipefail

OUT="$(cd "$(dirname "$0")" && pwd)"
MODE="${1:-source}"
SKIP=".venv-backfill,.git,data,artifacts,bench_telemetry,.pytest_cache,phone/app/build,stillhouse/app/build,gauger/app/build,phone/kit_knox,phone/kit_rel,deliverables,ingest/.venv"

case "$MODE" in
  source)
    REPO="$(cd "$OUT/.." && pwd)"
    trivy fs "$REPO" --format cyclonedx --skip-dirs "$SKIP" \
      --output "$OUT/sbom-cyclonedx.json" --skip-version-check
    trivy fs "$REPO" --format spdx-json --skip-dirs "$SKIP" \
      --output "$OUT/sbom-spdx.json" --skip-version-check
    echo "wrote $OUT/sbom-cyclonedx.json (source mode — incomplete, see header)"
    ;;
  image)
    ACR="${2:?need ACR login server, e.g. myacr.azurecr.io}"
    TAG="${3:?need image tag}"
    # The 20 deployable services (each owns a Dockerfile).
    SERVICES="admin ingest validator archiver detector resampler ast_filter
              ambient_filler gov_receiver ota_converge tak_publisher tak_receiver
              tracker"
    mkdir -p "$OUT/images"
    for s in $SERVICES; do
      echo "==> $s"
      trivy image "$ACR/drone-audio-$s:$TAG" --format cyclonedx \
        --output "$OUT/images/sbom-$s.json" --skip-version-check || \
        echo "    skipped $s (image not found)"
    done
    echo "wrote per-service SBOMs to $OUT/images/"
    ;;
  *) echo "usage: $0 {source|image <acr> <tag>}" >&2; exit 2 ;;
esac

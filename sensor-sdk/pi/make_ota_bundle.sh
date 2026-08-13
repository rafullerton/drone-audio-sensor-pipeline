#!/usr/bin/env bash
# Build an OTA bundle from this directory and print the descriptor to publish.
#
#   ./make_ota_bundle.sh [output-dir]
#
# Produces  pi-kit-<version_code>.tar.gz  plus the JSON to drop into the device's
# Cosmos config document. The pipeline serves that descriptor inside the
# Azure-signed /v1/device-config response; the sensor compares version_code,
# downloads, verifies the sha256, and installs.
#
# TO PUBLISH AN UPDATE:
#   1. bump VERSION_CODE in pi_sensor.py   (the fleet ignores anything <= current)
#   2. ./make_ota_bundle.sh
#   3. upload the tarball somewhere the sensor can reach over HTTPS
#   4. paste the printed "ota" object into the device config doc
#
# The sensor refuses OTA unless azure_public_key_pem is pinned — an unverified
# descriptor names code that runs as root, so the signature is the whole basis
# for trusting it.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="${1:-$HERE/dist}"
mkdir -p "$OUT"

VC="$(sed -n 's/^VERSION_CODE = \([0-9][0-9]*\).*/\1/p' "$HERE/pi_sensor.py" | head -1)"
AV="$(sed -n 's/^APP_VERSION = "\(.*\)".*/\1/p' "$HERE/pi_sensor.py" | head -1)"
[[ -n "$VC" ]] || { echo "cannot read VERSION_CODE from pi_sensor.py" >&2; exit 1; }

STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
PKG="$STAGE/pi-kit"
mkdir -p "$PKG"

# Exactly the files a release directory needs. install.sh lays down the same set;
# keep the two in step or an OTA'd sensor loses a module a fresh install has.
for f in pi_sensor.py pi_audio.py pi_soh.py pi_gps.py pi_ota.py \
         lora_link.py lora_gateway.py; do
    cp "$HERE/$f" "$PKG/$f"
done
for f in barrel_proof.py sensor_client.py; do
    if   [[ -f "$HERE/../$f" ]]; then cp "$HERE/../$f" "$PKG/$f"
    elif [[ -f "$HERE/$f"    ]]; then cp "$HERE/$f"    "$PKG/$f"
    else echo "MISSING $f" >&2; exit 1; fi
done

# Compile before shipping. The sensor re-checks on arrival, but failing here is
# free while failing there costs a rollback cycle on a remote board.
python3 -m compileall -q "$PKG" >/dev/null || { echo "bundle does not compile" >&2; exit 1; }
find "$PKG" -name '__pycache__' -prune -exec rm -rf {} + 2>/dev/null || true

TARBALL="$OUT/pi-kit-$VC.tar.gz"
# macOS/BSD tar writes an AppleDouble `._name` sibling for every entry unless
# this is set, which pollutes the archive root and confuses unpackers.
export COPYFILE_DISABLE=1
# Deterministic: sorted, fixed mtime/owner, so an unchanged tree yields an
# unchanged sha256 and you can tell a real change from a rebuild.
tar --sort=name --owner=0 --group=0 --numeric-owner \
    --mtime='UTC 2020-01-01' -czf "$TARBALL" -C "$STAGE" pi-kit 2>/dev/null \
  || tar -czf "$TARBALL" -C "$STAGE" pi-kit      # BSD tar fallback (macOS)

SHA="$(shasum -a 256 "$TARBALL" 2>/dev/null | cut -d' ' -f1 \
       || sha256sum "$TARBALL" | cut -d' ' -f1)"
SIZE="$(wc -c < "$TARBALL" | tr -d ' ')"

cat <<EOF

built: $TARBALL
  app_version   $AV
  version_code  $VC
  size          $SIZE bytes
  sha256        $SHA

Upload it, then put this in the device's Cosmos config document
(container: device config, id = the device_id, e.g. PATRICK-023):

  "ota": {
    "version_code": $VC,
    "url": "https://<host>/<path>/pi-kit-$VC.tar.gz",
    "sha256": "$SHA"
  }

The sensor picks it up on its next config poll (config_interval_s, default 300 s),
installs, restarts, and confirms once its first SoH heartbeat lands. Watch
otaPhase / otaPendingVersion / appVersionCode in SoH to follow the rollout.
EOF

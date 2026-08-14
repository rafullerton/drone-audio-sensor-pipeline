#!/usr/bin/env bash
# Port the shared MANAGEMENT-PLANE infrastructure from Bonded (phone/) into Gauger,
# rewriting the package. Gauger is a passive health monitor, so it takes ONLY the
# identity / config / SoH / OTA / time plumbing — none of Bonded's audio, streaming,
# or detection code. Edit the Bonded originals and re-run this to resync.
#
# Usage:  gauger/tools/port_shared.sh
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$HERE/../../phone/app/src/main/kotlin/com/dronesensor/app"
DST="$HERE/../app/src/main/kotlin/com/connectivity/monitor"
FROM_PKG="com.dronesensor.app"
TO_PKG="com.connectivity.monitor"

[ -d "$SRC" ] || { echo "Bonded source not found at $SRC" >&2; exit 1; }

# Pure-infrastructure files, reused VERBATIM (package rename only). NOTE the
# deliberate omissions vs Stillhouse: no audio/ (AntiAliasDecimator), no stream/
# (FlacEncoder) — Gauger never touches audio. location/ is kept only for the
# GeoPoint type referenced by SohUploader/DeviceHealthSnapshot signatures; Gauger
# never starts continuous location.
FILES=(
  identity/DeviceIdentity.kt
  identity/DeviceJws.kt
  identity/Es256Jws.kt
  identity/EnrollmentProvisioner.kt
  identity/KeyRotator.kt
  identity/ConfigPoller.kt
  net/TlsClients.kt
  time/TimeSync.kt
  # GG 1.23: Gauger now has INTEGER TIME-SERIES data (50 Hz magnetometer) to
  # compress, so it takes Bonded's proven MediaCodec FLAC encoder after all. It is
  # still true that Gauger never touches AUDIO — this encodes magnetometer counts.
  stream/FlacEncoder.kt
  # GG 1.23+: continuous magnetometer capture. Shared so Bonded and Gauger cannot
  # drift on the wire format; the ONLY difference is delivery cadence, which each
  # app passes into MagCollector (Gauger 60 s SoH, Bonded 5 s burst).
  mag/MagCollector.kt
  mag/MagUploader.kt
  location/LocationProvider.kt
  config/AppConfig.kt
  config/ProvisioningPayload.kt
  health/DeviceHealthSnapshot.kt
  health/SohUploader.kt
  health/CrashReporter.kt
  health/ImuProbe.kt
  admin/DeviceOwnerReceiver.kt
  admin/KioskController.kt
  admin/WipeHandler.kt
  update/OtaUpdater.kt
  update/OtaState.kt
  update/OtaInstallReceiver.kt
)

echo "porting ${#FILES[@]} shared files: $FROM_PKG -> $TO_PKG"
for rel in "${FILES[@]}"; do
  src="$SRC/$rel"
  dst="$DST/$rel"
  [ -f "$src" ] || { echo "  MISSING $rel (skipped)"; continue; }
  mkdir -p "$(dirname "$dst")"
  sed "s/${FROM_PKG//./\\.}/$TO_PKG/g" "$src" > "$dst"
  echo "  + $rel"
done

# Stamp a provenance header so nobody hand-edits a generated copy by mistake.
for rel in "${FILES[@]}"; do
  dst="$DST/$rel"
  [ -f "$dst" ] || continue
  if ! head -1 "$dst" | grep -q "GENERATED COPY"; then
    tmp="$(mktemp)"
    { echo "// GENERATED COPY of phone/.../$rel — edit the Bonded original + re-run"
      echo "// gauger/tools/port_shared.sh. Do not hand-edit this file."
      cat "$dst"; } > "$tmp"
    mv "$tmp" "$dst"
  fi
done
echo "done."

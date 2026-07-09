#!/usr/bin/env bash
#
# Port Bonded's proven, unchanged infrastructure into the Stillhouse namespace.
#
# Stillhouse REUSES Bonded's crypto/identity/management/kiosk code — but as a
# *totally separate app* (own applicationId, own OTA lineage), so rather than a
# shared Gradle module (which would couple the two builds) it takes a mechanical
# COPY with the package renamed. This is a faithful copy, not a hand-retype: run
# it once after cloning, and re-run it whenever the shared Bonded files change so
# Stillhouse picks up the fix. It NEVER writes into phone/ — copy is one-way.
#
# What is NOT ported (Stillhouse writes its own, because behaviour differs):
#   - AudioCaptureService  -> StillhouseService (event engine, not cadence upload)
#   - AudioFrameProducer   -> RingCapture (streams into the ring, no 5 s bursts)
#   - DroneSensorApplication/MainActivity/BootReceiver/PackageReplacedReceiver
#   - AppConfig            -> ported (Stillhouse adds tunables in StillhouseConfig)
#   - HealthReporter       -> the service's own SoH loop (no AudioUploader/IoT dep)
#   - the whole iot/ package (Stillhouse is IoT-free)
#
# Usage:  stillhouse/tools/port_shared.sh
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$HERE/../../phone/app/src/main/kotlin/com/dronesensor/app"
DST="$HERE/../app/src/main/kotlin/com/stillhouse/sensor"
FROM_PKG="com.dronesensor.app"
TO_PKG="com.stillhouse.sensor"

[ -d "$SRC" ] || { echo "Bonded source not found at $SRC" >&2; exit 1; }

# Pure-infrastructure files, reused VERBATIM (package rename only). If a file
# here later diverges for Stillhouse, remove it from this list and hand-maintain
# the Stillhouse copy.
FILES=(
  identity/DeviceIdentity.kt
  identity/DeviceJws.kt
  identity/Es256Jws.kt
  identity/EnrollmentProvisioner.kt
  identity/KeyRotator.kt
  identity/ConfigPoller.kt
  net/TlsClients.kt
  time/TimeSync.kt
  location/LocationProvider.kt
  config/AppConfig.kt
  config/ProvisioningPayload.kt
  health/DeviceHealthSnapshot.kt
  health/SohUploader.kt
  health/CrashReporter.kt
  audio/AntiAliasDecimator.kt
  stream/FlacEncoder.kt
  admin/DeviceOwnerReceiver.kt
  admin/KioskController.kt
  admin/WipeHandler.kt
  # NOTE: setup/ (WiFi-recovery + kiosk picker) is deferred to Phase 2 — it pulls
  # in the iot/ package (ConnectivityMonitor -> iot.ConnectionStatus) and is driven
  # by an Activity UI Stillhouse hasn't wired yet. Port it (plus iot/ConnectionStatus)
  # when wiring field WiFi recovery into StillhouseService/MainActivity.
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
  # Rename the package + all references. BuildConfig is regenerated per-app from
  # the manifest namespace, so BuildConfig references resolve to Stillhouse's.
  sed "s/${FROM_PKG//./\\.}/$TO_PKG/g" "$src" > "$dst"
  echo "  + $rel"
done

echo
echo "done. Ported files carry a generated-copy header note below; edit the"
echo "Bonded originals + re-run this script rather than editing the copies."
# Stamp a provenance header so nobody hand-edits a generated copy by mistake.
for rel in "${FILES[@]}"; do
  dst="$DST/$rel"
  [ -f "$dst" ] || continue
  if ! head -1 "$dst" | grep -q "GENERATED COPY"; then
    tmp="$(mktemp)"
    { echo "// GENERATED COPY of phone/.../$rel — edit the Bonded original + re-run"
      echo "// stillhouse/tools/port_shared.sh. Do not hand-edit this file."
      cat "$dst"; } > "$tmp"
    mv "$tmp" "$dst"
  fi
done

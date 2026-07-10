#!/usr/bin/env bash
#
# Build BOTH Stillhouse APKs — USB (standard) + Knox — with the REAL GANON baked
# in via Chaquopy. Run on a machine with the Android toolchain:
#   - Android SDK + platform 34
#   - Android NDK (Chaquopy + the native lib need it)
#   - a build Python 3.11 on PATH (Chaquopy's buildPython)
#   - the private ganon-v4 staged under validator/ganon_v4_pkg (scripts/stage_components.sh)
#
# Produces:
#   kit/dronesensor-sh<N>-usb.apk     — standard flavor, USB/ADB provisioning
#   kit_knox/connectivity-agent-sh<N>.apk  — knox flavor, Knox Mobile Enrollment
#
# Signing: -PdebugSign signs the R8 release with the shared debug key (interim,
# like phone/kit_rel) so any dev can build/load with no release HSM. Drop it +
# provide keystore.properties for a real release key.
#
# Usage:
#   stillhouse/tools/build_apks.sh "https://<ingest-fqdn>/v1/bursts"
set -euo pipefail

INGEST_URL="${1:-}"
[ -n "$INGEST_URL" ] || { echo "usage: build_apks.sh <ingestUrl .../v1/bursts>" >&2; exit 1; }

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$HERE/.."
cd "$ROOT"

echo "==> 1/4  port Bonded shared infra into the namespace"
tools/port_shared.sh

echo "==> 2/4  stage the REAL GANON package + models (Chaquopy sources)"
tools/stage_ganon.sh

echo "==> 3/4  assemble StandardRelease (USB) + KnoxRelease"
./gradlew --no-daemon \
  :app:assembleStandardRelease :app:assembleKnoxRelease \
  -PdebugSign -PingestUrl="$INGEST_URL"

VC="$(grep -E 'versionCode *=' app/build.gradle.kts | grep -oE '[0-9]+' | head -1)"
mkdir -p kit kit_knox
cp app/build/outputs/apk/standard/release/app-standard-release.apk "kit/dronesensor-sh${VC}-usb.apk"
cp app/build/outputs/apk/knox/release/app-knox-release.apk       "kit_knox/connectivity-agent-sh${VC}.apk"
# Ship the provisioner beside each APK so a kit is self-contained (cd kit && ./provision.sh).
cp tools/provision.sh kit/provision.sh
cp tools/provision.sh kit_knox/provision.sh

echo "==> 4/4  done"
echo "  USB : kit/dronesensor-sh${VC}-usb.apk        (cd kit && ./provision.sh)"
echo "  Knox: kit_knox/connectivity-agent-sh${VC}.apk (cd kit_knox && ./provision.sh)"
echo
echo "De-obfuscation maps (keep per build for field crash traces):"
echo "  app/build/outputs/mapping/standardRelease/mapping.txt"
echo "  app/build/outputs/mapping/knoxRelease/mapping.txt"

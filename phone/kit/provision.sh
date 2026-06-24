#!/usr/bin/env bash
#
# Prebuilt phone kit — one-command provisioner for the Drone Sensor app ("Bonded").
#
# Installs the prebuilt APK over USB, makes it Device Owner, keeps the screen
# awake, launches it, and watches until it files for enrollment. The ingest URL
# is already baked into the APK at build time — no -P flags needed here.
#
# AFTER this script reports PENDING: approve the phone in the admin "Pending
# Phones" page (pick a site; it adopts <CODEWORD>-NNN within ~90s and streams).
# A Knox-OTP phone instead auto-accepts and logs ENROLLED directly.
#
# Prereqs on the host: adb on PATH. On the phone: factory-fresh (NO Google
# account — Device Owner refuses otherwise), USB debugging on + "Allow"ed.
#
# Usage:
#   ./provision.sh                 # uses the APK next to this script
#   ./provision.sh path/to.apk     # override APK path
#
set -euo pipefail

PKG="com.dronesensor.app"
OWNER="$PKG/.admin.DeviceOwnerReceiver"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APK="${1:-$HERE/dronesensor-gen3.29-debug.apk}"

[ -f "$APK" ] || { echo "APK not found: $APK" >&2; exit 1; }
command -v adb >/dev/null || { echo "adb not on PATH" >&2; exit 1; }

echo "==> waiting for an authorized device…"
adb wait-for-device
state=$(adb get-state 2>/dev/null || echo unknown)
if [ "$state" != "device" ]; then
  echo "device state is '$state' — unlock the phone and tap Allow on the USB-debugging prompt, then re-run." >&2
  exit 1
fi
adb devices -l | sed -n '2p'

echo "==> installing $(basename "$APK")…"
adb install -r -g "$APK"

echo "==> setting Device Owner…"
if adb shell dpm set-device-owner "$OWNER" 2>&1 | tee /dev/stderr | grep -q "Success"; then
  echo "    Device Owner set."
else
  echo "    WARNING: could not set Device Owner (already an owner, or an account exists on the device)." >&2
fi

echo "==> keeping screen awake + launching app…"
adb shell svc power stayon true || true
adb shell input keyevent KEYCODE_WAKEUP || true
adb shell monkey -p "$PKG" -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1 || true

echo "==> watching for enrollment (Ctrl-C to stop)…"
adb logcat -c || true
adb logcat -v time -s EnrollProvisioner:V DeviceEnroll:V ConfigPoller:V AudioUploader:V | \
while IFS= read -r line; do
  echo "$line"
  case "$line" in
    *"PENDING: enrollment filed"*)
      echo ""
      echo "================================================================"
      echo "  PENDING — now approve this phone in admin → Pending Phones."
      echo "  Pick a site; it adopts <CODEWORD>-NNN and streams within ~90s."
      echo "================================================================"
      ;;
    *"ENROLLED:"*|*"APPROVED: adopted"*)
      echo ""
      echo "================================================================"
      echo "  ACTIVE — phone adopted its assigned name and is going live."
      echo "================================================================"
      ;;
  esac
done

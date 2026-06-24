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
# RELOADING A PHONE THAT ALREADY HAS THE APP:
#   The app installs itself as Device Owner. Android will NOT let adb remove a
#   (non-testOnly) Device Owner, clear its data, or uninstall it — so a plain
#   reinstall keeps the OLD identity and the phone never re-registers. To reload
#   as a genuinely fresh device you must FACTORY WIPE it:
#       ./provision.sh --wipe      # guided recovery factory reset
#   then re-enable USB debugging and run ./provision.sh again for a clean install.
#   This script auto-detects the Device-Owner state and tells you when a wipe is
#   required rather than half-provisioning.
#
# Prereqs on the host: adb on PATH. On the phone: factory-fresh (NO Google
# account — Device Owner refuses otherwise), USB debugging on + "Allow"ed.
#
# Usage:
#   ./provision.sh                 # clean install on a fresh device
#   ./provision.sh path/to.apk     # override APK path
#   ./provision.sh --wipe          # factory-wipe an already-provisioned phone
#
set -euo pipefail

PKG="com.dronesensor.app"
OWNER="$PKG/.admin.DeviceOwnerReceiver"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APK="$HERE/dronesensor-gen3.29-debug.apk"
WIPE=0

for arg in "$@"; do
  case "$arg" in
    --wipe|-w) WIPE=1 ;;
    -h|--help) sed -n '2,30p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) APK="$arg" ;;
  esac
done

command -v adb >/dev/null || { echo "adb not on PATH" >&2; exit 1; }

echo "==> waiting for an authorized device…"
adb wait-for-device
state="$(adb get-state 2>/dev/null || echo unknown)"
if [ "$state" != "device" ]; then
  echo "device state is '$state' — unlock the phone and tap Allow on the USB-debugging prompt, then re-run." >&2
  exit 1
fi
adb devices -l | sed -n '2p'

is_device_owner() { adb shell dumpsys device_policy 2>/dev/null | grep -q "package=$PKG"; }
app_installed()   { adb shell pm list packages 2>/dev/null | tr -d '\r' | grep -qx "package:$PKG"; }

# --- factory wipe (reload path) --------------------------------------------
if [ "$WIPE" = 1 ]; then
  cat <<'EOF'

==> FACTORY WIPE via recovery
The phone will reboot into the Android Recovery menu. On the phone:
  1) Volume Down to highlight  Wipe data/factory reset   -> press Power
  2) Highlight  Factory data reset  (or Yes)             -> press Power
  3) When done, highlight  Reboot system now             -> press Power

It boots to the Setup Wizard. Then, by hand:
  - Skip Google sign-in, connect Wi-Fi, stop at the home screen.
  - Re-enable USB debugging: About phone -> Software information ->
    tap Build number x7; Developer options -> USB debugging on; tap Allow.
  - Re-run:  ./provision.sh    (clean install on the now-fresh device)

EOF
  printf "Reboot to recovery and wipe now? [y/N] "
  read -r ans
  case "$ans" in
    y|Y|yes|YES) adb reboot recovery; echo "rebooting to recovery…" ;;
    *) echo "aborted."; exit 1 ;;
  esac
  exit 0
fi

# --- reload guard: already a Device Owner ----------------------------------
if is_device_owner; then
  cat <<EOF >&2

!! Device already provisioned — $PKG is Device Owner.
   Android won't let adb remove a non-testOnly Device Owner, so the old identity
   persists and the phone will NOT re-register (this is the cause of the
   "device owner is already set" error). To reload it as a fresh device:

       ./provision.sh --wipe     # guided factory reset

   then re-enable USB debugging and run ./provision.sh again.
EOF
  exit 2
fi

# Installed but NOT Device Owner: safe to uninstall for a clean slate.
if app_installed; then
  echo "==> app present but not Device Owner — uninstalling for a clean install…"
  adb uninstall "$PKG" >/dev/null 2>&1 || true
fi

# --- clean install ----------------------------------------------------------
[ -f "$APK" ] || { echo "APK not found: $APK" >&2; exit 1; }

echo "==> installing $(basename "$APK")…"
adb install -r -g "$APK"

echo "==> setting Device Owner…"
if adb shell dpm set-device-owner "$OWNER" 2>&1 | tee /dev/stderr | grep -q "Success"; then
  echo "    Device Owner set."
else
  echo "    WARNING: could not set Device Owner — a Google account likely exists on the" >&2
  echo "    device (Device Owner requires a factory-fresh, account-free device)." >&2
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

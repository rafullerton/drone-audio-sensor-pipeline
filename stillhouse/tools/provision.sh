#!/usr/bin/env bash
#
# Stillhouse one-command provisioner (USB/ADB) — the edge-detection sensor app.
#
# Installs the prebuilt APK over USB, makes it Device Owner, grants the runtime
# permissions it needs (mic + location), keeps the screen awake, launches it, and
# watches until it enrolls. The ingest URL is baked into the APK at build time
# (build_apks.sh -PingestUrl=…) — no flags needed here.
#
# Works for BOTH flavors, auto-detected from the APK:
#   standard  applicationId com.stillhouse.sensor   (kit/dronesensor-sh<N>-usb.apk)
#   knox      applicationId com.connectivity.agent  (kit_knox/connectivity-agent-sh<N>.apk)
# The Device Owner class is always com.stillhouse.sensor.admin.DeviceOwnerReceiver
# (the code namespace), regardless of applicationId — this script handles that.
#
# AFTER it reports PENDING: approve the device in admin → "Pending Phones" (pick a
# site; it adopts <CODEWORD>-NNN within ~90s). A Knox-OTP device auto-accepts and
# logs ENROLLED directly.  App label on the device is "Acoustic Monitor".
#
# RELOAD NOTE: a Device Owner can't be removed by adb (Android blocks uninstall /
# data-clear of a non-testOnly Device Owner), so a plain reinstall keeps the OLD
# identity and never re-registers. To reload as a fresh device, factory WIPE:
#     ./provision.sh --wipe
# To push a new build WITHOUT wiping (keeps Device Owner + identity):
#     ./provision.sh --update
#
# Prereqs: adb on PATH. Device factory-fresh (NO Google account — Device Owner
# refuses otherwise), USB debugging on + "Allow"ed.
#
# Usage:
#   ./provision.sh                  # clean install on a fresh device
#   ./provision.sh path/to.apk      # override APK path
#   ./provision.sh --update         # update app on a provisioned device (no wipe)
#   ./provision.sh --wipe           # guided factory reset
#   PKG=com.connectivity.agent ./provision.sh   # force flavor if auto-detect fails
#   WATCH_SECS=120 ./provision.sh   # shorter enrollment-watch window
#
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OWNER_CLASS="com.stillhouse.sensor.admin.DeviceOwnerReceiver"   # code namespace, both flavors
WIPE=0; UPDATE=0; APK=""

for arg in "$@"; do
  case "$arg" in
    --wipe|-w)   WIPE=1 ;;
    --update|-u) UPDATE=1 ;;
    -h|--help)   sed -n '2,45p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *)           APK="$arg" ;;
  esac
done

command -v adb >/dev/null || { echo "adb not on PATH" >&2; exit 1; }

# --- device must be connected (needed for both wipe and provision) ----------
echo "==> waiting for an authorized device…"
adb wait-for-device
[ "$(adb get-state 2>/dev/null || echo unknown)" = "device" ] || {
  echo "device not ready — unlock it and tap Allow on the USB-debugging prompt, then re-run." >&2; exit 1; }
adb devices -l | sed -n '2p'

# --- factory wipe: device-agnostic, needs no APK/package --------------------
if [ "$WIPE" = 1 ]; then
  cat <<'EOF'

==> FACTORY WIPE via recovery
The device reboots into Android Recovery. On the device:
  1) Volume Down to  Wipe data/factory reset   -> Power
  2)  Factory data reset  (or Yes)             -> Power
  3)  Reboot system now                        -> Power
Then: skip Google sign-in, connect Wi-Fi, re-enable USB debugging (Build number
x7 -> Developer options -> USB debugging), and run ./provision.sh again.
EOF
  printf "Reboot to recovery and wipe now? [y/N] "; read -r ans
  case "$ans" in y|Y|yes|YES) adb reboot recovery; echo "rebooting to recovery…";; *) echo "aborted."; exit 1;; esac
  exit 0
fi

# --- locate the APK: arg, else newest in THIS dir, else sibling kit dirs -----
if [ -z "$APK" ]; then
  APK="$(ls -t "$HERE"/*.apk 2>/dev/null | head -1 || true)"
  [ -n "$APK" ] || APK="$(ls -t "$HERE"/../kit/*.apk "$HERE"/../kit_knox/*.apk 2>/dev/null | head -1 || true)"
fi
[ -n "$APK" ] && [ -f "$APK" ] || { echo "no APK found (pass a path, or build with tools/build_apks.sh)" >&2; exit 1; }

# --- flavor/package: $PKG override, else deterministic from the APK filename -
# build_apks.sh names them dronesensor-<N>-usb.apk / connectivity-agent-<N>.apk.
# (No aapt: it's absent/broken in new build-tools and would abort under set -e.)
if [ -z "${PKG:-}" ]; then
  case "$(basename "$APK")" in
    *connectivity-agent*|*knox*) PKG="com.connectivity.agent" ;;
    *) PKG="com.stillhouse.sensor" ;;
  esac
fi
OWNER="$PKG/$OWNER_CLASS"
echo "==> APK: $(basename "$APK")"
echo "==> package: $PKG   (Device Owner: $OWNER)"

is_device_owner() { adb shell dumpsys device_policy 2>/dev/null | grep -q "package=$PKG"; }
app_installed()   { adb shell pm list packages 2>/dev/null | tr -d '\r' | grep -qx "package:$PKG"; }
# The package that currently owns the device (ANY app — e.g. Bonded), or empty.
current_owner_pkg() {
  adb shell dumpsys device_policy 2>/dev/null | tr -d '\r' \
    | grep -A5 "Device Owner" | grep -oE "package=[a-zA-Z0-9_.]+" | head -1 | cut -d= -f2
}

grant() { adb shell pm grant "$PKG" "$1" >/dev/null 2>&1 || true; }
grant_runtime_perms() {
  echo "==> granting runtime permissions (mic + location + notifications)…"
  for p in android.permission.RECORD_AUDIO \
           android.permission.ACCESS_FINE_LOCATION \
           android.permission.ACCESS_COARSE_LOCATION \
           android.permission.ACCESS_BACKGROUND_LOCATION \
           android.permission.POST_NOTIFICATIONS \
           android.permission.READ_PHONE_STATE; do grant "$p"; done
}

launch_and_watch() {
  echo "==> keeping screen awake + launching…"
  adb shell svc power stayon true || true
  adb shell input keyevent KEYCODE_WAKEUP || true
  adb shell monkey -p "$PKG" -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1 || true

  WATCH_SECS="${WATCH_SECS:-240}"
  echo "==> watching for enrollment (up to ${WATCH_SECS}s; Ctrl-C to stop)…"
  adb logcat -c || true
  LOG_TMP="$(mktemp)"
  adb logcat -v time -s EnrollProvisioner:V ConfigPoller:V SohUploader:V StillhouseService:V >"$LOG_TMP" 2>&1 &
  local LOG_PID=$!
  trap 'kill "$LOG_PID" 2>/dev/null || true; rm -f "$LOG_TMP"' RETURN

  local seen_pending=0
  local deadline=$(( SECONDS + WATCH_SECS ))
  while [ "$SECONDS" -lt "$deadline" ]; do
    if grep -qE "ENROLLED:|APPROVED: adopted" "$LOG_TMP"; then
      grep -E "ENROLLED:|APPROVED: adopted" "$LOG_TMP" | tail -1
      echo; echo "================================================================"
      echo "  ACTIVE — device adopted its assigned name and is going live."
      echo "================================================================"; return 0
    fi
    if [ "$seen_pending" -eq 0 ] && grep -q "PENDING: enrollment filed" "$LOG_TMP"; then
      seen_pending=1
      grep "PENDING: enrollment filed" "$LOG_TMP" | tail -1
      echo; echo "================================================================"
      echo "  PENDING — approve this device in admin → Pending Phones."
      echo "  Pick a site; it adopts <CODEWORD>-NNN and streams within ~90s."
      echo "  (still watching for go-live…)"
      echo "================================================================"
    fi
    sleep 3
  done
  if [ "$seen_pending" -eq 1 ]; then
    echo; echo "Filed PENDING but not approved within ${WATCH_SECS}s — approve in"
    echo "admin → Pending Phones; it goes live ~90s after approval."; return 0
  fi
  echo "No enrollment signal within ${WATCH_SECS}s — check Wi-Fi, USB, and logcat." >&2
  return 1
}

# --- update path: keep Device Owner + identity, just push the new build --------
if [ "$UPDATE" = 1 ]; then
  is_device_owner || { echo "not provisioned as Device Owner — run without --update for a clean install." >&2; exit 2; }
  echo "==> updating app in place (keeps Device Owner + identity)…"
  adb install -r -g "$APK"
  grant_runtime_perms
  launch_and_watch; exit $?
fi

# --- reload guard: THIS app already owns the device ------------------------
if is_device_owner; then
  cat <<EOF >&2

!! Device already provisioned — $PKG is Device Owner.
   Android won't let adb remove a non-testOnly Device Owner, so the old identity
   persists and it will NOT re-register. Choose:
       ./provision.sh --update   # push a new build, keep identity (no wipe)
       ./provision.sh --wipe     # factory reset for a genuinely fresh device
EOF
  exit 2
fi

# --- cross-owner guard: a DIFFERENT app owns the device (e.g. Bonded) -------
# Android allows exactly one Device Owner, so converting a phone that runs the
# old software to Stillhouse REQUIRES a factory wipe first — set-device-owner
# would otherwise fail with a misleading error. Detect it and direct to --wipe.
OTHER_OWNER="$(current_owner_pkg || true)"
if [ -n "$OTHER_OWNER" ] && [ "$OTHER_OWNER" != "$PKG" ]; then
  cat <<EOF >&2

!! This device is Device Owner'd by a DIFFERENT app: $OTHER_OWNER
   $( [ "$OTHER_OWNER" = "com.dronesensor.app" ] && echo "(that's Bonded — the old phone software)." )
   Android permits only ONE Device Owner, so Stillhouse can't take over without a
   factory reset. Wipe first, then re-run:
       ./provision.sh --wipe
EOF
  exit 2
fi

# Installed but NOT Device Owner: uninstall for a clean slate.
if app_installed; then
  echo "==> app present but not Device Owner — uninstalling for a clean install…"
  adb uninstall "$PKG" >/dev/null 2>&1 || true
fi

echo "==> installing $(basename "$APK")…"
adb install -r -g "$APK"

echo "==> setting Device Owner…"
if adb shell dpm set-device-owner "$OWNER" 2>&1 | tee /dev/stderr | grep -q "Success"; then
  echo "    Device Owner set."
else
  echo "    WARNING: could not set Device Owner — a Google account likely exists" >&2
  echo "    (Device Owner requires a factory-fresh, account-free device)." >&2
fi

grant_runtime_perms
launch_and_watch

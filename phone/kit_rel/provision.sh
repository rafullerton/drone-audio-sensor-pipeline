#!/usr/bin/env bash
#
# Prebuilt phone kit (HARDENED) — provisioner for the Drone Sensor app ("Bonded").
#
# Same flow as ../kit/provision.sh, but ships the R8-OBFUSCATED build
# (dronesensor-gen3.<N>-obf-debug.apk): identical behaviour, but the dex is
# shrunk + renamed so it's much harder to pull apart. INTERIM: it's still signed
# with the shared DEBUG key, so any dev can build/load it with no release
# keystore/HSM. (Production signing — release key in Key Vault — is a later step;
# see kit_rel/README.md.) Rebuild from phone/ with:
#   ./gradlew :app:assembleStandardRelease -PdebugSign -PingestUrl=…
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
# The enrollment watch exits on its own: 0 once the phone is ACTIVE (or filed
# PENDING and awaiting admin approval), 1 if nothing happens within WATCH_SECS
# (default 240). Override with WATCH_SECS=<seconds>.
#
# Usage:
#   ./provision.sh                 # clean install on a fresh device
#   ./provision.sh path/to.apk     # override APK path
#   ./provision.sh --update        # update the app on an ALREADY-provisioned
#                                  # phone (keeps Device Owner + identity — no
#                                  # wipe, no re-enrollment)
#   ./provision.sh --wipe          # factory-wipe an already-provisioned phone
#   ./provision.sh --yes           # skip the obfuscated-build warning prompt
#   WATCH_SECS=120 ./provision.sh  # shorter enrollment-watch window
#
set -euo pipefail

PKG="com.dronesensor.app"
OWNER="$PKG/.admin.DeviceOwnerReceiver"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APK="$HERE/dronesensor-bonded4.2-obf-debug.apk"
WIPE=0
UPDATE=0
ASSUME_YES="${ASSUME_YES:-0}"

for arg in "$@"; do
  case "$arg" in
    --wipe|-w) WIPE=1 ;;
    --update|-u) UPDATE=1 ;;
    --yes|-y) ASSUME_YES=1 ;;
    -h|--help) sed -n '2,30p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) APK="$arg" ;;
  esac
done

# ─────────────────────────────────────────────────────────────────────────────
# READ BEFORE USE — this is the OBFUSCATED (R8) build. (--wipe doesn't install it,
# so it skips this gate and uses its own confirm.)
if [ "$WIPE" != 1 ]; then
  cat <<'WARN' >&2

  ┌──────────────────────────────────────────────────────────────────────┐
  │  ⚠  OBFUSCATED BUILD — VERIFY BEFORE FIELD USE                         │
  │                                                                        │
  │  This kit ships the R8 shrunk/renamed APK. R8 can break reflection or  │
  │  serialization paths that the plain build doesn't, so a phone loaded   │
  │  from here MUST be smoke-tested end to end before you rely on it:      │
  │  load → files PENDING → admin approves → STREAMING, with no crashes    │
  │  and no "AudioUploader … 401".                                         │
  │                                                                        │
  │  If anything misbehaves, fall back to the readable build in ../kit.    │
  │  Signing is INTERIM (debug key) — not the production release key.      │
  └──────────────────────────────────────────────────────────────────────┘

WARN
  if [ "$ASSUME_YES" != 1 ]; then
    printf "Proceed with the obfuscated build? [y/N] " >&2
    read -r _ack
    case "$_ack" in
      y|Y|yes|YES) : ;;
      *) echo "aborted." >&2; exit 1 ;;
    esac
  fi
fi
# ─────────────────────────────────────────────────────────────────────────────

command -v adb >/dev/null || { echo "adb not on PATH" >&2; exit 1; }

echo "==> waiting for an authorized device…"
adb wait-for-device
state="$(adb get-state 2>/dev/null || echo unknown)"
if [ "$state" != "device" ]; then
  echo "device state is '$state' — unlock the phone and tap Allow on the USB-debugging prompt, then re-run." >&2
  exit 1
fi
adb devices -l | sed -n '2p'

# --- keep this host authorized across reboots & idle weeks ------------------
# 1) The "Allow" tap must have been "Always allow from this computer" — a
#    one-time Allow is lost on reboot (the phone then shows "unauthorized"
#    and, once the app's kiosk lock-task is up, the re-auth dialog is
#    suppressed, so it can't be re-accepted without leaving kiosk).
# 2) Android 11+ auto-revokes adb authorizations unused for 7 days
#    (adb_allowed_connection_time). 0 = never expire. No-op on Android 9/10.
adb shell settings put global adb_allowed_connection_time 0 2>/dev/null \
  && echo "==> adb auth auto-expiry disabled (adb_allowed_connection_time=0)" \
  || echo "==> note: could not set adb_allowed_connection_time (pre-Android-11 device — not needed)"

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

# --- update path: new APK onto an already-provisioned phone -----------------
# Keeps Device Owner, the Keystore signing key, and the enrolled identity —
# the phone does NOT re-register. Signature must match the installed build
# (debug-signed kit over debug-signed install; a release-signed APK won't -r
# over a debug-signed install).
if [ "$UPDATE" = 1 ]; then
  is_device_owner || echo "note: $PKG is not Device Owner on this phone — plain app update anyway." >&2
  app_installed || { echo "!! $PKG is not installed — run ./provision.sh (fresh provision) instead." >&2; exit 2; }
  [ -f "$APK" ] || { echo "APK not found: $APK" >&2; exit 1; }
  old_vc="$(adb shell dumpsys package "$PKG" 2>/dev/null | grep -m1 versionName | tr -d '\r' | sed 's/^ *//')"
  echo "==> updating $PKG (installed: ${old_vc:-unknown}) with $(basename "$APK")…"
  adb install -r -g "$APK"
  new_vc="$(adb shell dumpsys package "$PKG" 2>/dev/null | grep -m1 versionName | tr -d '\r' | sed 's/^ *//')"
  echo "==> now: ${new_vc:-unknown}"
  echo "==> relaunching app…"
  adb shell monkey -p "$PKG" -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1 || true
  echo "==> update done — identity/enrollment untouched."
  exit 0
fi

# --- reload guard: already a Device Owner ----------------------------------
if is_device_owner; then
  cat <<EOF >&2

!! Device already provisioned — $PKG is Device Owner.

   Updating the app?  You don't need to re-provision — this keeps the
   phone's identity/enrollment and just installs the new build:

       ./provision.sh --update

   Reloading as a FRESH device (new identity, must be re-approved)?
   Android won't let adb remove a non-testOnly Device Owner, so the old
   identity persists and the phone will NOT re-register (this is the cause
   of the "device owner is already set" error). Instead:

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

# Watch logcat until the phone reaches a terminal state, then EXIT:
#   - ENROLLED / APPROVED: adopted  -> active, done (exit 0)
#   - PENDING: enrollment filed     -> keep watching for go-live, but the device
#                                      is filed; exit 0 at the deadline if not yet
#                                      approved (approval is a separate admin step)
#   - nothing within WATCH_SECS     -> exit 1 (check Wi-Fi/USB/logs)
WATCH_SECS="${WATCH_SECS:-240}"
echo "==> watching for enrollment (up to ${WATCH_SECS}s; Ctrl-C to stop)…"
adb logcat -c || true
LOG_TMP="$(mktemp)"
adb logcat -v time -s EnrollProvisioner:V DeviceEnroll:V ConfigPoller:V AudioUploader:V >"$LOG_TMP" 2>&1 &
LOG_PID=$!
trap 'kill "$LOG_PID" 2>/dev/null || true; rm -f "$LOG_TMP"' EXIT

seen_pending=0
deadline=$(( SECONDS + WATCH_SECS ))
while [ "$SECONDS" -lt "$deadline" ]; do
  if grep -qE "ENROLLED:|APPROVED: adopted" "$LOG_TMP"; then
    grep -E "ENROLLED:|APPROVED: adopted" "$LOG_TMP" | tail -1
    echo ""
    echo "================================================================"
    echo "  ACTIVE — phone adopted its assigned name and is going live."
    echo "================================================================"
    exit 0
  fi
  if [ "$seen_pending" -eq 0 ] && grep -q "PENDING: enrollment filed" "$LOG_TMP"; then
    seen_pending=1
    grep "PENDING: enrollment filed" "$LOG_TMP" | tail -1
    echo ""
    echo "================================================================"
    echo "  PENDING — now approve this phone in admin → Pending Phones."
    echo "  Pick a site; it adopts <CODEWORD>-NNN and streams within ~90s."
    echo "  (still watching for go-live…)"
    echo "================================================================"
  fi
  sleep 3
done

if [ "$seen_pending" -eq 1 ]; then
  echo ""
  echo "Filed PENDING but not approved within ${WATCH_SECS}s — approve in"
  echo "admin → Pending Phones; it goes live ~90s after you approve."
  exit 0
fi
echo "No enrollment signal within ${WATCH_SECS}s — check Wi-Fi, USB, and logcat." >&2
exit 1

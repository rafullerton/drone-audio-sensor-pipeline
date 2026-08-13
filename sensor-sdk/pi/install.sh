#!/usr/bin/env bash
# Raspberry Pi installer for the drone-audio sensor kit.
#
#   sudo ./install.sh                 # install + enable the service
#   sudo ./install.sh --no-service    # install files only
#
# Targets Raspberry Pi OS (Bullseye/Bookworm) or Ubuntu 22.04/24.04 on a Pi 3B+.
#
# LAYOUT (changed in 1.1.0 to support OTA):
#   /opt/drone-sensor/venv                 interpreter — never updated OTA
#   /var/lib/drone-sensor/releases/<vc>/   one directory per version
#   /var/lib/drone-sensor/current          symlink -> the active release
#
# Code moved out of /opt because the systemd unit runs with ProtectSystem=strict,
# which makes /opt read-only to the service. OTA has to be able to write its own
# code, and only /var/lib/drone-sensor is writable.
#
# PRESERVED ACROSS REINSTALLS: device.pem (the sensor's identity), state.json
# (its device id) and /etc/drone-sensor/sensor.toml. Re-running is safe and keeps
# the sensor the same sensor.
set -euo pipefail

PREFIX=/opt/drone-sensor
CONFDIR=/etc/drone-sensor
STATEDIR=/var/lib/drone-sensor
SERVICE=drone-sensor.service
INSTALL_SERVICE=1
[[ "${1:-}" == "--no-service" ]] && INSTALL_SERVICE=0

[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

VERSION_CODE="$(sed -n 's/^VERSION_CODE = \([0-9][0-9]*\).*/\1/p' "$HERE/pi_sensor.py" | head -1)"
[[ -n "$VERSION_CODE" ]] || { echo "cannot read VERSION_CODE from pi_sensor.py" >&2; exit 1; }
RELEASE="$STATEDIR/releases/$VERSION_CODE"
echo "==> installing version_code $VERSION_CODE"

echo "==> apt dependencies"
apt-get update -qq
# alsa-utils = arecord (capture), flac = the encoder, python3-cryptography from
# apt avoids a slow, failure-prone Rust build of the pip wheel on a Pi 3B.
apt-get install -y --no-install-recommends \
    python3 python3-venv python3-pip python3-cryptography \
    alsa-utils flac

echo "==> layout"
install -d -m 0755 "$PREFIX" "$CONFDIR"
install -d -m 0700 "$STATEDIR" "$STATEDIR/spool" "$STATEDIR/releases"

# --- clean up the pre-1.1.0 layout ----------------------------------------
# Old installs kept .py files directly in /opt/drone-sensor. Left in place they
# are dead code that shadows nothing but confuses anyone reading the box, and a
# stale pi_sensor.py there would still be runnable by hand.
shopt -s nullglob
OLD=( "$PREFIX"/*.py )
if (( ${#OLD[@]} )); then
    echo "    removing ${#OLD[@]} file(s) from the old /opt layout"
    rm -f "${OLD[@]}"
    rm -rf "$PREFIX/__pycache__" "$PREFIX/systemd" "$PREFIX/examples"
fi
shopt -u nullglob

echo "==> release $VERSION_CODE"
rm -rf "$RELEASE"
install -d -m 0755 "$RELEASE"
for f in pi_sensor.py pi_audio.py pi_soh.py pi_gps.py pi_ota.py lora_link.py lora_gateway.py; do
    install -m 0755 "$HERE/$f" "$RELEASE/$f"
done
for f in barrel_proof.py sensor_client.py; do
    if   [[ -f "$HERE/../$f" ]]; then install -m 0644 "$HERE/../$f" "$RELEASE/$f"
    elif [[ -f "$HERE/$f"    ]]; then install -m 0644 "$HERE/$f"    "$RELEASE/$f"
    else echo "MISSING $f — copy it next to install.sh" >&2; exit 1; fi
done

# Atomic activation, same mechanism OTA uses.
ln -sfn "$RELEASE" "$STATEDIR/current.new"
mv -Tf "$STATEDIR/current.new" "$STATEDIR/current"
echo "    active: $(readlink -f "$STATEDIR/current")"

# Drop any release that is neither current nor the immediate predecessor, so a
# long-lived sensor does not accumulate every version it has ever run.
KEEP="$(readlink -f "$STATEDIR/current")"
for d in "$STATEDIR"/releases/*; do
    [[ -d "$d" && "$(readlink -f "$d")" != "$KEEP" ]] || continue
    # keep the highest-numbered non-current release as the rollback target
    [[ "$(basename "$d")" == "$(ls -1v "$STATEDIR/releases" | grep -v "^$VERSION_CODE$" | tail -1)" ]] && continue
    rm -rf "$d"
done

# Clear a stale OTA pin/marker: a hand reinstall is an explicit operator action
# and should un-stick a sensor that rolled back and pinned itself.
rm -f "$STATEDIR/ota-pending.json" "$STATEDIR/ota-pinned.json"

echo "==> python environment"
python3 -m venv --system-site-packages "$PREFIX/venv"
"$PREFIX/venv/bin/pip" install --quiet --upgrade pip
"$PREFIX/venv/bin/pip" install --quiet -r "$HERE/requirements.txt" || {
    echo "NOTE: optional extras failed to install (spidev/pyserial/tomli)."
    echo "      Core audio streaming still works; LoRa and GPS may not."
}

if [[ ! -f "$CONFDIR/sensor.toml" ]]; then
    install -m 0640 "$HERE/sensor.toml.example" "$CONFDIR/sensor.toml"
    echo "==> wrote $CONFDIR/sensor.toml — EDIT IT before starting"
else
    echo "==> keeping existing $CONFDIR/sensor.toml"
    if grep -qE '^\s*audio_device\s*=\s*"default"' "$CONFDIR/sensor.toml"; then
        cat <<'EOF'

    WARNING: your config still has audio_device = "default".
    On a Pi that resolves to nothing (no onboard capture) and the sensor will
    look silent. Change it to "auto":

        sudo sed -i 's/^audio_device.*/audio_device = "auto"/' /etc/drone-sensor/sensor.toml
EOF
    fi
fi

echo
echo "==> capture devices detected:"
arecord -l || echo "    NONE — attach a USB microphone; a Pi has no audio input."

if [[ $INSTALL_SERVICE -eq 1 ]]; then
    echo "==> systemd unit"
    install -m 0644 "$HERE/systemd/$SERVICE" "/etc/systemd/system/$SERVICE"
    systemctl daemon-reload
    systemctl enable "$SERVICE"
    cat <<EOF

Installed version_code $VERSION_CODE. Next:

  1. Edit    $CONFDIR/sensor.toml      (ingest_url, otp, audio_device)
  2. Verify  sudo $PREFIX/venv/bin/python $STATEDIR/current/pi_sensor.py --selftest
  3. Start   sudo systemctl restart $SERVICE
  4. Watch   journalctl -u $SERVICE -f

EOF
else
    echo "Installed without the service (--no-service)."
fi

echo "==> time sync check"
if timedatectl show --property=NTPSynchronized --value 2>/dev/null | grep -qi '^yes$'; then
    echo "    NTP synchronized — good."
else
    cat <<'EOF'
    WARNING: clock is NOT NTP-synchronized.

    A Pi 3B has no battery-backed RTC. Until the clock is right the sensor will
    hold bursts rather than stamp them with a wrong captured_ms (which would file
    audio into the wrong archive hour). Fix with network NTP, or a GPS HAT, before
    deploying somewhere without connectivity.
EOF
fi

if ! grep -qE '^\s*azure_public_key_pem\s*=\s*"[^"]+"' "$CONFDIR/sensor.toml" 2>/dev/null; then
    cat <<'EOF'

==> NOTE: azure_public_key_pem is not set.
    Cloud responses are accepted WITHOUT signature verification, and OTA is
    REFUSED (an unverified update descriptor is a remote-code-execution path).
    Pin the key to enable OTA.
EOF
fi
